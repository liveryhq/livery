"""A conan package's recipe, its build into the conan cache, and its release.

The recipe, ``conanfile.py``, declares the version and the
requirements. ``conan create`` builds the package into the conan
cache. A release saves the cache per host and uploads it to a conan
remote, or attaches it to the member's release on a forge that hosts no
conan registry, and a consumer restores it from there. The workspace's
conan members resolve one another from their sources through the conan
workspace file at the root (``WORKSPACE_FILE``), the fragment this
extension declares.
"""

from __future__ import annotations

import ast
import base64
import hashlib
import json
import os
import platform
import re
import sys
import tempfile
import threading
from collections.abc import Generator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, NoReturn, cast

from livery.footman import fail
from livery.workshop_sdk import (
    ExecRequest,
    PackageInfo,
    SdkError,
    answer,
    exec_tool,
    find_workspace_root,
    normalize_relpath,
    parse_toml_text,
    read_file,
)

#: The eight closed toolroom host keys in ASCII-sorted order.
_HOSTS: tuple[str, ...] = (
    "linux-arm64",
    "linux-arm64-musl",
    "linux-x64",
    "linux-x64-musl",
    "macos-arm64",
    "macos-x64",
    "windows-arm64",
    "windows-x64",
)

_GLIBC_LOADERS: dict[str, tuple[str, ...]] = {
    "x64": (
        "/lib64/ld-linux-x86-64.so.2",
        "/lib/x86_64-linux-gnu/ld-linux-x86-64.so.2",
    ),
    "arm64": (
        "/lib/ld-linux-aarch64.so.1",
        "/lib/aarch64-linux-gnu/ld-linux-aarch64.so.1",
    ),
}

_KNOWN_EXTENSION_REQUIRES: dict[str, tuple[str, ...]] = {
    "conan": ("cpp",),
    "cmake": ("cpp",),
    "nanobind": ("python", "cpp", "conan"),
    "scikit-build-core": ("python", "cmake", "cpp"),
    "maturin": ("python", "rust"),
}


def _host_key() -> str:
    """Return the active host key matching ``livery.toolroom.host_key()``."""
    override = os.environ.get("TOOLROOM_HOST", "").strip()
    if override in _HOSTS:
        return override
    systems = {"Windows": "windows", "Darwin": "macos", "Linux": "linux"}
    machines = {
        "amd64": "x64",
        "x86_64": "x64",
        "x64": "x64",
        "arm64": "arm64",
        "aarch64": "arm64",
    }
    plat = systems.get(platform.system(), "linux")
    arch = machines.get(platform.machine().lower(), "x64")
    if plat == "linux" and sys.platform.startswith("linux"):
        has_glibc = any(Path(p).exists() for p in _GLIBC_LOADERS[arch])
        return f"linux-{arch}" if has_glibc else f"linux-{arch}-musl"
    return f"{plat}-{arch}"


@dataclass(frozen=True)
class ConanResult:
    """Process exit code and decoded UTF-8 stdout/stderr from a Conan invocation."""

    code: int
    stdout: str = ""
    stderr: str = ""


@dataclass(frozen=True)
class ConanTarget:
    """Registry target descriptor matching the workshop's registry-target shape."""

    kind: str = "conan"
    url: str = ""
    local: bool = False
    releases: bool = False
    read_only: bool = False
    token: str = ""
    publish_url: str = ""

    @classmethod
    def from_table(cls, table: Mapping[str, Any]) -> ConanTarget:
        """Decode a registry-target mapping."""
        return cls(
            kind=str(table.get("kind") or "conan"),
            url=str(table.get("url") or ""),
            local=bool(table.get("local", False)),
            releases=bool(table.get("releases", False)),
            read_only=bool(table.get("read_only", False)),
            token=str(table.get("token") or ""),
            publish_url=str(table.get("publish_url") or ""),
        )


@dataclass(frozen=True)
class ConanPackageView:
    """Lightweight package view for Conan workspace and closure inspection."""

    directory: Path
    path: str
    name: str
    extensions: tuple[str, ...]
    depends: tuple[tuple[str, str], ...] = ()


def _expand_extensions(raw: Sequence[str]) -> tuple[str, ...]:
    seen: list[str] = []
    queue = list(raw)
    while queue:
        cur = queue.pop(0)
        if cur and cur not in seen:
            seen.append(cur)
            queue.extend(_KNOWN_EXTENSION_REQUIRES.get(cur, ()))
    return tuple(seen)


def _pkg_dir(package: Any) -> Path:
    raw_dir = getattr(package, "directory", None)
    if isinstance(raw_dir, Path):
        return raw_dir
    meta = cast("Mapping[str, Any]", package.metadata)
    return Path(str(meta["directory"]))


def _pkg_root(package: Any) -> Path:
    pkg_dir = _pkg_dir(package)
    found = find_workspace_root(str(pkg_dir))
    if found is not None:
        return Path(found)
    ws_root = Path(str(answer("workshop.workspace-dir")))
    rel = str(getattr(package, "path", ""))
    if rel and (
        pkg_dir == ws_root / rel or pkg_dir.resolve().is_relative_to(ws_root.resolve())
    ):
        return ws_root
    raise ValueError(f"{pkg_dir} is not inside a workspace")


def _rel_target_for_root(root: Path) -> str:
    ws_dir = Path(str(answer("workshop.workspace-dir")))
    return root.resolve().relative_to(ws_dir.resolve()).as_posix() or "."


def _pkg_extensions(package: Any) -> tuple[str, ...]:
    own = tuple(str(e) for e in getattr(package, "extensions", ()))
    root = _pkg_root(package)
    if _rel_target_for_root(root) == ".":
        info = answer("workshop.package", str(getattr(package, "path", ".")))
        if isinstance(info, Mapping) and isinstance(info.get("extensions"), list):
            return _expand_extensions((*own, *(str(e) for e in info["extensions"])))
    return _expand_extensions(own)


def _discover_packages_at(root: Path) -> tuple[ConanPackageView, ...]:
    rel_root = _rel_target_for_root(root)
    raw_pkgs: list[Mapping[str, Any]] = answer("workshop.packages", rel_root)
    views: list[ConanPackageView] = []
    for item in raw_pkgs:
        p_info = PackageInfo.from_data(item)
        raw_deps = p_info.metadata.get("depends")
        deps = tuple(
            (str(d.get("path") or ""), str(d.get("kind") or "runtime"))
            for d in (raw_deps if isinstance(raw_deps, (list, tuple)) else ())
            if isinstance(d, Mapping)
        )
        meta_dir = p_info.metadata.get("directory")
        pkg_dir = (
            Path(meta_dir)
            if isinstance(meta_dir, str) and meta_dir
            else (root / p_info.path if p_info.path != "." else root)
        )
        views.append(
            ConanPackageView(
                directory=pkg_dir,
                path=p_info.path,
                name=p_info.name,
                extensions=_expand_extensions(p_info.extensions),
                depends=deps,
            )
        )
    return tuple(views)


def _undeployed(name: str) -> NoReturn:
    fail(str(answer(f"workshop.undeployed:{name}")))


def conan_requirements(conanfile: Path) -> dict[str, str]:
    """The conan references a recipe declares, name to version text.

    Reads the ``requires`` class attribute (a string or a tuple) and
    ``self.requires("...")`` calls, without importing conan: the
    recipe is parsed as source. ``"acme-native/[>=0.1.0]"`` answers
    ``{"acme-native": "[>=0.1.0]"}``.
    """
    refs: list[str] = []
    tree = ast.parse(conanfile.read_text("utf-8"))

    def _constants(node: ast.AST) -> list[str]:
        found = []
        for inner in ast.walk(node):
            if isinstance(inner, ast.Constant) and isinstance(inner.value, str):
                found.append(inner.value)
        return found

    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id == "requires":
                    refs.extend(_constants(node.value))
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "requires"
        ):
            refs.extend(_constants(node.args[0]) if node.args else [])
    entries: dict[str, str] = {}
    for ref in refs:
        name, _, version = ref.partition("/")
        if name and version:
            entries[name] = version
    return entries


def _new_consumer_recipe(package: Any, reference: str) -> str:
    """Create a minimal consumer ``conanfile.py`` declaring *reference*."""
    exts = _pkg_extensions(package)
    generator = (
        "PkgConfigDeps" if "rust" in exts and "cmake" not in exts else "CMakeDeps"
    )
    return (
        f'"""Compile-time Conan requirements for {package.name}."""\n\n'
        "from conan import ConanFile\n\n\n"
        "class ConsumerConan(ConanFile):\n"
        '    """Conan dependencies consumed at build time."""\n\n'
        '    settings = "os", "compiler", "build_type", "arch"\n'
        f'    generators = "{generator}"\n'
        f"    requires = ({reference},)\n"
    )


def declare_requirement(package: Any, dependency: Any, floor: str) -> list[str] | None:
    """Add ``<dependency>/[>=<floor>]`` to the recipe's requires; the files changed."""
    if not is_conan_package(dependency):
        return None
    conanfile = _pkg_dir(package) / RECIPE_FILE
    reference = f'"{dependency.name}/[^{floor}]"'
    if not conanfile.is_file():
        conanfile.write_text(_new_consumer_recipe(package, reference), encoding="utf-8")
        return [RECIPE_FILE]
    declared = conan_requirements(conanfile)
    if dependency.name in declared:
        return []
    text = conanfile.read_text("utf-8")
    match = re.search(r"^(\s*)requires = \((.*?)\)$", text, flags=re.M | re.S)
    if match is not None:
        indent, inner = match.group(1), match.group(2).strip()
        items = [item.strip() for item in inner.split(",") if item.strip()]
        items.append(reference)
        body = ", ".join(items) + ("," if len(items) == 1 else "")
        text = (
            text[: match.start()] + f"{indent}requires = ({body})" + text[match.end() :]
        )
    elif declared:
        fail(
            f"{conanfile} declares its requirements without a `requires = (...)`"
            f" tuple to add {reference} to; add the requirement by hand"
        )
    else:
        text = _opened_requires(conanfile, text, reference)
    conanfile.write_text(text, encoding="utf-8")
    return [RECIPE_FILE]


def _opened_requires(conanfile: Path, text: str, reference: str) -> str:
    """*text*, the recipe *conanfile*, with a ``requires`` tuple holding *reference*."""
    recipe = next(
        (
            node
            for node in ast.parse(text).body
            if isinstance(node, ast.ClassDef)
            and any(
                (isinstance(base, ast.Name) and base.id == "ConanFile")
                or (isinstance(base, ast.Attribute) and base.attr == "ConanFile")
                for base in node.bases
            )
        ),
        None,
    )
    if recipe is None or recipe.body[0].lineno == recipe.lineno:
        fail(
            f"{conanfile} defines no recipe class with its body on lines of its"
            f" own to open a `requires = (...)` tuple in for {reference}; add the"
            " requirement by hand"
        )
    methods = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
    leading: list[ast.stmt] = []
    for statement in recipe.body:
        if isinstance(statement, methods):
            break
        leading.append(statement)
    lines = text.splitlines(keepends=True)
    first = lines[recipe.body[0].lineno - 1]
    opened = f"{first[: len(first) - len(first.lstrip())]}requires = ({reference},)\n"
    if leading:
        end = leading[-1].end_lineno or leading[-1].lineno
        lines[end - 1] = lines[end - 1].rstrip("\n") + "\n"
        lines.insert(end, opened)
    else:
        method = cast(
            "ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef", recipe.body[0]
        )
        top = min(node.lineno for node in (method, *method.decorator_list))
        lines.insert(top - 1, opened + "\n")
    return "".join(lines)


def _conan_edge_refs(conanfile: Path) -> list[tuple[str, str, str]]:
    """Return ``(name, version_range, kind)`` tuples from a Conan recipe."""
    attr_kinds = {
        "requires": "runtime",
        "test_requires": "test",
        "tool_requires": "build",
    }
    raw_refs: list[tuple[str, str]] = []
    tree = ast.parse(conanfile.read_text("utf-8"))

    def _constants(node: ast.AST) -> list[str]:
        return [
            inner.value
            for inner in ast.walk(node)
            if isinstance(inner, ast.Constant) and isinstance(inner.value, str)
        ]

    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id in attr_kinds:
                    kind = attr_kinds[target.id]
                    raw_refs.extend((ref, kind) for ref in _constants(node.value))
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr in attr_kinds
            and node.args
        ):
            kind = attr_kinds[node.func.attr]
            raw_refs.extend((ref, kind) for ref in _constants(node.args[0]))
    entries: list[tuple[str, str, str]] = []
    for ref, kind in raw_refs:
        name, _, version = ref.partition("/")
        if name and version:
            entries.append((name.strip(), version.strip(), kind))
    return entries


def _conan_floor(version_range: str) -> str:
    """Extract a clean SemVer floor from a Conan version expression."""
    match = re.search(r"(\d+(?:\.\d+)*)", version_range)
    return match.group(1) if match else ""


def manifest_edges(package: Any) -> tuple[dict[str, str], ...]:
    """Extract sibling Conan edges from *package*'s ``conanfile.py``."""
    pkg_dir = _pkg_dir(package)
    conanfile = pkg_dir / RECIPE_FILE
    if not conanfile.is_file():
        return ()
    ws_root = _pkg_root(package)

    by_name: dict[str, str] = {}
    rel_root = _rel_target_for_root(ws_root)
    try:
        raw_siblings: list[Mapping[str, Any]] = answer(
            "workshop.raw-packages", rel_root
        )
    except (SdkError, ValueError):
        return ()
    for sib in raw_siblings:
        sib_path = normalize_relpath(str(sib.get("path") or "."))
        if sib_path == str(getattr(package, "path", "")):
            continue
        sib_exts = _expand_extensions(
            tuple(str(e) for e in (sib.get("extensions") or ()))
        )
        sib_dir = ws_root / sib_path
        has_conan = EXTENSION in sib_exts or (sib_dir / RECIPE_FILE).is_file()
        if not has_conan and rel_root == ".":
            has_conan = read_file(f"{sib_path}/{RECIPE_FILE}") is not None
        if not has_conan:
            continue
        by_name[str(sib["name"]).strip()] = sib_path

    edges: list[dict[str, str]] = []
    seen: set[tuple[str, str, str]] = set()
    for name, version_range, kind in _conan_edge_refs(conanfile):
        sib_target = by_name.get(name)
        if sib_target is None:
            continue
        floor = _conan_floor(version_range)
        key = (sib_target, kind, floor)
        if key not in seen:
            seen.add(key)
            edges.append({"target": sib_target, "kind": kind, "floor": floor})
    return tuple(edges)


def declared_requirements(package: Any) -> dict[str, str]:
    """The conan references the package's recipe declares."""
    conanfile = _pkg_dir(package) / "conanfile.py"
    if not conanfile.is_file():
        return {}
    return conan_requirements(conanfile)


def current_version(package: Any) -> str:
    """The version the recipe's ``version`` attribute declares."""
    text = (_pkg_dir(package) / "conanfile.py").read_text("utf-8")
    match = re.search(r'^\s*version = "([^"]+)"$', text, re.M)
    return match.group(1) if match else "0.1.0"


def recipe_identity_from_text(text: str) -> dict[str, Any] | None:
    """Parse identity fields from a publishing Conan recipe's source text.

    Returns ``None`` for consumer-only recipes that do not declare both
    ``name`` and ``version`` string attributes on their ``ConanFile`` class
    (or at module top level).
    """
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return None
    attrs: dict[str, str] = {}

    def _collect(stmts: list[ast.stmt]) -> None:
        for stmt in stmts:
            if (
                isinstance(stmt, ast.Assign)
                and isinstance(stmt.value, ast.Constant)
                and isinstance(stmt.value.value, str)
            ):
                for target in stmt.targets:
                    if isinstance(target, ast.Name) and target.id in (
                        "name",
                        "version",
                        "description",
                    ):
                        attrs[target.id] = stmt.value.value.strip()

    for node in tree.body:
        if not isinstance(node, ast.ClassDef):
            continue
        is_recipe = any(
            (isinstance(base, ast.Name) and base.id == "ConanFile")
            or (isinstance(base, ast.Attribute) and base.attr == "ConanFile")
            for base in node.bases
        )
        if not is_recipe:
            continue
        _collect(node.body)
        break
    if not attrs.get("name") or not attrs.get("version"):
        for node in tree.body:
            if isinstance(node, ast.ClassDef):
                _collect(node.body)
        _collect(tree.body)
    if not attrs.get("name") or not attrs.get("version"):
        return None
    return {
        "name": attrs["name"],
        "description": attrs.get("description", ""),
        "publish": True,
    }


def recipe_identity(package: Any) -> dict[str, Any] | None:
    """Read identity mapping from *package*'s ``conanfile.py`` (or ``None``)."""
    pkg_dir = _pkg_dir(package)
    recipe = pkg_dir / RECIPE_FILE
    if recipe.is_file():
        return recipe_identity_from_text(recipe.read_text("utf-8"))
    try:
        ws_root = _pkg_root(package)
    except ValueError:
        return None
    rel_root = _rel_target_for_root(ws_root)
    pkg_path = normalize_relpath(str(getattr(package, "path", ".")))
    vfs_path = (
        f"{pkg_path}/{RECIPE_FILE}"
        if rel_root == "."
        else f"{rel_root}/{pkg_path}/{RECIPE_FILE}"
    )
    raw = read_file(vfs_path)
    if raw is None:
        return None
    return recipe_identity_from_text(raw.decode("utf-8", errors="replace"))


def names_a_reference(package: Any) -> bool:
    """Whether *package*'s recipe declares both ``name`` and ``version``."""
    return recipe_identity(package) is not None


def is_conan_package(member: Any) -> bool:
    """Whether *member* holds conan and its recipe names a reference."""
    return EXTENSION in _pkg_extensions(member) and names_a_reference(member)


def raise_floors(package: Any, floors: Mapping[str, str]) -> list[str]:
    """Raise each requirement on a member released with *package*; the files changed."""
    recipe = _pkg_dir(package) / RECIPE_FILE
    if not floors or not recipe.is_file():
        return []
    ws_root = _pkg_root(package)
    own_path = str(getattr(package, "path", ""))
    names = {
        member.name: floors[member.path]
        for member in _discover_packages_at(ws_root)
        if member.path in floors and member.path != own_path
    }
    text = original = recipe.read_text("utf-8")
    for name, version in names.items():
        text = re.sub(
            rf'("{re.escape(name)}/\[)(?:\^|>=)[^\]"]+(\]")',
            rf"\g<1>^{version}\g<2>",
            text,
        )
    if text == original:
        return []
    recipe.write_text(text, encoding="utf-8")
    return [RECIPE_FILE]


def stamp_version(package: Any) -> _Stamper:
    """Where a conan package's version lives, ready to stamp."""
    return _Stamper(package)


class _Stamper:
    """Stamp a version into the recipe's ``version``, idempotently."""

    def __init__(self, package: Any) -> None:
        self._package = package

    def homes(self) -> list[Path]:
        """The recipe, the one file the version lives in."""
        return [_pkg_dir(self._package) / "conanfile.py"]

    def stamp(self, version: str) -> list[str]:
        """Write *version* into ``conanfile.py``; what changed."""
        conanfile = _pkg_dir(self._package) / "conanfile.py"
        text = conanfile.read_text("utf-8")
        stamped, count = re.subn(
            r'^(\s*)version = "[^"]+"$',
            rf'\g<1>version = "{version}"',
            text,
            count=1,
            flags=re.M,
        )
        if count != 1:
            fail(f"{conanfile} has no version line to stamp")
        if stamped == text:
            return []
        conanfile.write_text(stamped, encoding="utf-8")
        return ["conanfile.py"]


#: The variables a process reads its temp directory from: ``TMPDIR`` on
#: POSIX, ``TEMP`` and ``TMP`` on Windows.
TEMP_VARIABLES = ("TMPDIR", "TEMP", "TMP")


def _conan(
    package_dir: Path, *args: str, env: dict[str, str] | None = None
) -> ConanResult:
    """Run one ``conan`` invocation in a dedicated temp directory."""
    child_env = {**os.environ, **(env or {})}
    ws_dir = Path(str(answer("workshop.workspace-dir")))
    found_ws = find_workspace_root(str(package_dir))
    search_root = Path(found_ws) if found_ws is not None else ws_dir
    rel_search = search_root.resolve().relative_to(ws_dir.resolve()).as_posix() or "."
    conan_bin_raw = answer("workshop.tool-path:conan", rel_search)
    if isinstance(conan_bin_raw, str) and conan_bin_raw:
        conan_parent = str(Path(conan_bin_raw).parent)
        existing = child_env.get("PATH", "")
        child_env["PATH"] = (
            f"{conan_parent}{os.pathsep}{existing}" if existing else conan_parent
        )
    with tempfile.TemporaryDirectory(prefix="conan-") as temp:
        own = dict.fromkeys(TEMP_VARIABLES, temp)
        merged = {**child_env, **own}
        rel_cwd = package_dir.resolve().relative_to(ws_dir.resolve()).as_posix() or "."
        try:
            res = exec_tool(
                ExecRequest(
                    argv=("conan", *args),
                    cwd=rel_cwd,
                    env=merged,
                )
            )
        except (SdkError, OSError):
            _undeployed("conan")
        return ConanResult(
            code=res.exit_code,
            stdout=res.stdout_text,
            stderr=res.stderr_text,
        )


#: The remote name the workshop configures on the conan client.
CONAN_REMOTE = "workshop"

#: How a saved cache is named, per package version and host.
CACHE_NAME = "{name}-{version}-{host}.tgz"


def cache_name(name: str, version: str, host: str = "") -> str:
    """The saved-cache file name for *name* at *version* on *host*."""
    return CACHE_NAME.format(
        name=name,
        version=version,
        host=host or _host_key(),
    )


#: The recipe a conan member holds, the one file its reference is read from.
RECIPE_FILE = "conanfile.py"

#: The conan workspace file at the workspace root.
WORKSPACE_FILE = "conanws.yml"

#: The name a package lists this extension by.
EXTENSION = "conan"


def workspace_file(root: Path, *, absolute: bool = False) -> str:
    """The conan workspace file for *root*: each conan member, from its source."""
    entries = [
        f"  - path: {(root / member.path).as_posix()}"
        if absolute
        else f"  - path: {member.path}"
        for member in _discover_packages_at(root)
        if is_conan_package(member)
    ]
    lines = [
        "# The conan workspace: a conan command run inside this folder",
        "# resolves each package below from its source tree. Rendered from",
        "# the members packaged with conan; the gate keeps it matching.",
        *(["packages:", *entries] if entries else ["packages: []"]),
    ]
    return "\n".join(lines) + "\n"


#: Serializes and refcounts nested ``workspace_aside`` blocks per resolved root.
_WORKSPACE_ASIDE_LOCK = threading.RLock()
_WORKSPACE_ASIDE_COUNTS: dict[Path, int] = {}


@contextmanager
def workspace_aside(root: Path) -> Generator[None]:
    """Hide *root*'s conan workspace so members resolve from the conan cache."""
    resolved = root.resolve()
    path = resolved / WORKSPACE_FILE
    aside = path.with_name(f"{WORKSPACE_FILE}.aside")
    entered = False
    with _WORKSPACE_ASIDE_LOCK:
        depth = _WORKSPACE_ASIDE_COUNTS.get(resolved, 0)
        if depth > 0 or path.is_file():
            if depth == 0:
                os.replace(path, aside)
            _WORKSPACE_ASIDE_COUNTS[resolved] = depth + 1
            entered = True
    if not entered:
        yield
        return
    try:
        yield
    finally:
        with _WORKSPACE_ASIDE_LOCK:
            remaining = _WORKSPACE_ASIDE_COUNTS[resolved] - 1
            if remaining == 0:
                del _WORKSPACE_ASIDE_COUNTS[resolved]
                if aside.is_file():
                    os.replace(aside, path)
            else:
                _WORKSPACE_ASIDE_COUNTS[resolved] = remaining


def save_cache(package: Any, version: str, into: Path) -> Path:
    """Save this host's built package out of the conan cache; the file."""
    into.mkdir(parents=True, exist_ok=True)
    archive = into / cache_name(package.name, version)
    result = _conan(
        _pkg_dir(package),
        "cache",
        "save",
        f"{package.name}/{version}:*",
        "--file",
        str(archive),
    )
    if result.code != 0:
        fail(
            f"conan cache save ({package.name}/{version}) exited"
            f" {result.code}:\n{result.stdout[-3000:]}{result.stderr[-2000:]}"
        )
    return archive


def restore_cache(archive: Path, *, cwd: Path) -> None:
    """Restore the package a saved cache file holds into the conan cache."""
    result = _conan(cwd, "cache", "restore", str(archive))
    if result.code != 0:
        fail(
            f"conan cache restore ({archive.name}) exited {result.code}:\n"
            f"{result.stdout[-3000:]}{result.stderr[-2000:]}"
        )


def collected_caches(package: Any, version: str) -> list[Path]:
    """The saved caches in *package*'s ``dist/`` for *version*, in name order."""
    dist = _pkg_dir(package) / "dist"
    named = (dist / cache_name(package.name, version, host) for host in _HOSTS)
    return sorted(path for path in named if path.is_file())


def restore_collected(package: Any, version: str) -> None:
    """Restore every saved cache collected for *version* into the conan cache."""
    caches = collected_caches(package, version)
    pkg_dir = _pkg_dir(package)
    if not caches:
        dist = pkg_dir / "dist"
        held = sorted(path.name for path in dist.iterdir()) if dist.is_dir() else []
        fail(
            f"{package.name}: dist/ holds no saved conan cache for {version}; it"
            f" holds {', '.join(held) or 'nothing'}. Each leg of the job that"
            f" builds {package.name} saves one, named like"
            f" {cache_name(package.name, version)}: re-run the release so that"
            " job saves them before the wave."
        )
    for cache in caches:
        restore_cache(cache, cwd=pkg_dir)
        print(f"  conan: {package.name}/{version} restored from dist/{cache.name}")


def publish_artifact(
    package: Any,
    root: Path,
    *,
    version: str,
    target: Any,
    prebuilt: bool = False,
) -> bool:
    """Publish the package to the resolved target: conan's publish step calls it."""
    if getattr(target, "releases", False):
        return publish_to_releases(package, root, version=version)
    if prebuilt:
        restore_collected(package, version)
    return publish(
        package,
        str(target.url),
        version=version,
        local=bool(target.local),
        token=str(getattr(target, "token", "") or ""),
    )


def changelog_entry(package: Any, version: str) -> str:
    """The changelog section for *version*; empty when there is none."""
    changelog = _pkg_dir(package) / "CHANGELOG.md"
    if not changelog.is_file():
        return ""
    lines = changelog.read_text("utf-8").splitlines()
    heads = [
        index
        for index, line in enumerate(lines)
        if line.startswith("## ") and version in line
    ]
    if not heads:
        return ""
    start = heads[0] + 1
    end = next(
        (index for index in range(start, len(lines)) if lines[index].startswith("## ")),
        len(lines),
    )
    return "\n".join(lines[start:end]).strip()


def _b64_json(payload: Mapping[str, Any]) -> str:
    return base64.urlsafe_b64encode(json.dumps(payload).encode("utf-8")).decode("ascii")


def publish_to_releases(package: Any, root: Path, *, version: str) -> bool:
    """Attach every host's saved cache and a sealed manifest to the member's release."""
    caches = collected_caches(package, version)
    if not caches:
        fail(
            f"{package.name}: no saved conan cache in dist/ for {version}."
            " Each wheel platform's leg saves one"
            f" ({cache_name(package.name, version)}) and the collection"
            " brings them here, so this wave ran without the matrix."
        )
    encoded = _b64_json(
        {
            "package": str(getattr(package, "path", ".")),
            "package_name": str(package.name),
            "version": version,
            "files": [str(c) for c in caches],
            "body": changelog_entry(package, version),
            "content_types": {cache.name: "application/gzip" for cache in caches},
        }
    )
    rel_root = _rel_target_for_root(root)
    return bool(answer(f"workshop.release-assets:upload:{encoded}", rel_root))


def publish(
    package: Any, target_url: str, *, version: str, local: bool, token: str = ""
) -> bool:
    """Upload the recipe to the resolved target; False when already there."""
    pkg_dir = _pkg_dir(package)
    ref = f"{package.name}/{version}"
    if local:
        directory = Path(target_url)
        directory.mkdir(parents=True, exist_ok=True)
        archive = directory / f"{package.name}-{version}.tgz"
        result = _conan(
            pkg_dir,
            "cache",
            "save",
            f"{ref}:*",
            "--file",
            str(archive),
        )
        if result.code != 0:
            fail(
                f"conan cache save ({ref}) exited {result.code}:\n"
                f"{result.stdout[-3000:]}{result.stderr[-2000:]}"
            )
        return True
    added = _conan(
        pkg_dir,
        "remote",
        "add",
        CONAN_REMOTE,
        target_url,
        "--force",
    )
    if added.code != 0:
        fail(
            f"conan remote add {CONAN_REMOTE} {target_url} exited"
            f" {added.code}:\n{added.stdout}{added.stderr}"
        )
    result = _conan(
        pkg_dir,
        "upload",
        ref,
        "-r",
        CONAN_REMOTE,
        "--confirm",
        env=_login_env(token),
    )
    if result.code != 0:
        output = f"{result.stdout}{result.stderr}"
        if "already" in output.lower() and "exist" in output.lower():
            print(f"  {package.name}: already uploaded; walking past")
            return False
        hint = ""
        if "401" in output or "auth" in output.lower():
            hint = (
                "\n  the remote wants credentials: set"
                " CONAN_LOGIN_USERNAME and CONAN_PASSWORD (conan's own"
                " variables) and re-run"
            )
        fail(f"conan upload ({ref}) exited {result.code}:\n{output[-3000:]}{hint}")
    return True


#: The user conan logs in as with a registry's token.
TOKEN_USER = "workshop"


def _login_env(token: str) -> dict[str, str]:
    """Conan's login for the ``workshop`` remote from *token*; empty to add none."""
    scope = CONAN_REMOTE.upper()
    own = (
        "CONAN_LOGIN_USERNAME",
        "CONAN_PASSWORD",
        f"CONAN_LOGIN_USERNAME_{scope}",
        f"CONAN_PASSWORD_{scope}",
    )
    if not token or any(os.environ.get(name) for name in own):
        return {}
    ci_job_token = os.environ.get("CI_JOB_TOKEN", "")
    user = "ci_job_token" if ci_job_token and token == ci_job_token else TOKEN_USER
    return {
        f"CONAN_LOGIN_USERNAME_{scope}": user,
        f"CONAN_PASSWORD_{scope}": token,
    }


class ConanRegistry:
    """The wave's probe against a conan target; fits the Registry seam."""

    def __init__(self, target: Any, *, root: Path) -> None:
        self._target = target
        self._url = str(target.url)
        self._local = bool(target.local)
        self._cwd = root
        self._root = root

    def versions(self, name: str) -> tuple[str, ...]:
        """The published versions of *name* at the target."""
        if getattr(self._target, "releases", False):
            return self._released_versions(name)
        if self._local:
            directory = Path(self._url)
            prefix = f"{name}-"
            return tuple(
                sorted(
                    path.name[len(prefix) : -len(".tgz")]
                    for path in directory.glob(f"{prefix}*.tgz")
                )
            )
        _conan(self._cwd, "remote", "add", CONAN_REMOTE, self._url, "--force")
        login = _login_env(str(getattr(self._target, "token", "") or ""))
        result = _conan(
            self._cwd,
            "list",
            f"{name}/*",
            "-r",
            CONAN_REMOTE,
            "--format=json",
            **({"env": login} if login else {}),
        )
        if result.code != 0:
            return ()
        try:
            data = json.loads(result.stdout)
        except ValueError:
            return ()
        listed = data.get(CONAN_REMOTE, {})
        versions = []
        for ref in listed:
            _, _, version = str(ref).partition("/")
            if version:
                versions.append(version)
        return tuple(sorted(versions))

    def _released_versions(self, name: str) -> tuple[str, ...]:
        """The versions whose release is sealed by a valid manifest for *name*."""
        encoded = _b64_json(
            {
                "name": name,
                "target": {
                    "kind": str(getattr(self._target, "kind", "conan")),
                    "url": self._url,
                    "local": self._local,
                    "releases": bool(getattr(self._target, "releases", False)),
                    "read_only": bool(getattr(self._target, "read_only", False)),
                    "token": str(getattr(self._target, "token", "") or ""),
                    "publish_url": str(getattr(self._target, "publish_url", "") or ""),
                },
            }
        )
        rel_root = _rel_target_for_root(self._root)
        found = answer(f"workshop.release-versions:{encoded}", rel_root)
        return tuple(str(v) for v in found) if isinstance(found, list) else ()


def restore_from_releases(root: Path, name: str, version: str, *, cwd: Path) -> None:
    """Restore *name* at *version* from a verified release store into conan cache."""
    wanted = cache_name(name, version)
    rel_root = _rel_target_for_root(root)
    with tempfile.TemporaryDirectory() as scratch:
        encoded = _b64_json(
            {
                "kind": "conan",
                "package_name": name,
                "version": version,
                "dest": scratch,
                "wanted_names": [wanted],
            }
        )
        restored: list[str] = answer(
            f"workshop.release-assets:restore:{encoded}", rel_root
        )
        restore_cache(Path(restored[0]), cwd=cwd)
    print(f"  conan: {name}/{version} restored from releases")


def verify_digest(name: str, data: bytes, digest: str) -> None:
    """Check *data* against the forge's *digest*; a mismatch refuses."""
    if not digest:
        print(f"  conan: {name} carries no digest on the release; not verified")
        return
    algorithm, _, expected = digest.partition(":")
    if algorithm != "sha256":
        fail(
            f"{name}: the release reports a {algorithm or 'nameless'} digest,"
            " and the restore verifies sha256; upload it again from a"
            " forge that reports one"
        )
    actual = hashlib.sha256(data).hexdigest()
    if actual != expected:
        fail(
            f"{name}: the downloaded cache does not match the release's"
            f" digest (wanted {expected}, read {actual}); the release asset"
            " changed under the tag"
        )


def profile_path(environ: Mapping[str, str]) -> Path:
    """Conan's default profile file: under ``CONAN_HOME``, else ``~/.conan2``."""
    home = environ.get("CONAN_HOME") or str(Path.home() / ".conan2")
    return Path(home) / "profiles" / "default"


def profile_names_compiler(path: Path) -> bool:
    """Whether the profile file at *path* names a compiler under ``[settings]``."""
    try:
        text = path.read_text("utf-8")
    except (OSError, UnicodeDecodeError):
        return False
    section = ""
    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith("[") and line.endswith("]"):
            section = line[1:-1].strip()
            continue
        if section != "settings" or "=" not in line:
            continue
        key, _, value = line.partition("=")
        if key.strip() == "compiler" and value.strip():
            return True
    return False


#: Held while one call checks and makes the default profile.
_PROFILE_LOCK = threading.Lock()


def ensure_profile(cwd: Path, *, env: Mapping[str, str] | None = None) -> list[str]:
    """Make conan's default profile name a compiler; a line when it was replaced."""
    child_env = dict(env) if env is not None else None
    profile_env = os.environ if env is None else env
    with _PROFILE_LOCK:
        if profile_names_compiler(profile_path(profile_env)):
            return []
        _detect_profile(cwd, "--exist-ok", env=child_env)
        if "compiler" in _host_settings(cwd, env=child_env):
            return []
        _detect_profile(cwd, "--force", env=child_env)
        settings = _host_settings(cwd, env=child_env)
    compiler = settings.get("compiler")
    if compiler is None:
        fail(
            "conan's default profile names no compiler, and `conan profile"
            " detect` found none on this machine: install a C and C++"
            " compiler, or name one with CC and CXX, then re-run"
        )
    named = f"{compiler} {settings.get('compiler.version', '')}".rstrip()
    return [f"  conan: the default profile named no compiler; detected again: {named}"]


def _detect_profile(cwd: Path, mode: str, *, env: dict[str, str] | None = None) -> None:
    """Run ``conan profile detect`` with *mode*, ``--exist-ok`` or ``--force``."""
    result = _conan(cwd, "profile", "detect", mode, env=env)
    if result.code != 0:
        fail(
            f"conan profile detect exited {result.code}:\n"
            f"{result.stdout}{result.stderr}"
        )


def _host_settings(cwd: Path, *, env: dict[str, str] | None = None) -> dict[str, str]:
    """The host settings of conan's default profile, read from its JSON."""
    result = _conan(cwd, "profile", "show", "--format=json", env=env)
    if result.code != 0:
        fail(
            f"conan profile show exited {result.code}:\n{result.stdout}{result.stderr}"
        )
    settings: dict[str, str] = json.loads(result.stdout)["host"]["settings"]
    return settings


def build(package: Any, root: Path, *, epoch: int = 0) -> Path:
    """Package *package* through ``conan create``; the conan cache dir."""
    del epoch
    from livery.extensions.conan import _consumer

    pkg_dir = _pkg_dir(package)
    _consumer.check_rust_staticlib_closure(pkg_dir, root)
    build_env = (
        _consumer.rust_build_env(root) if _consumer._workspace_has_rust(root) else None
    )
    create_args: list[str] = ["create", "."]
    if "cmake" in _pkg_extensions(package) and _consumer._ninja_available(
        root, build_env if build_env is not None else os.environ
    ):
        create_args.extend(["-c", "tools.cmake.cmaketoolchain:generator=Ninja"])
    with workspace_aside(root):
        if build_env is not None:
            for line in ensure_profile(pkg_dir, env=build_env):
                print(line)
            result = _conan(pkg_dir, *create_args, env=build_env)
        else:
            for line in ensure_profile(pkg_dir):
                print(line)
            result = _conan(pkg_dir, *create_args)
    if result.code != 0:
        fail(
            f"conan create ({package.name}) exited {result.code}:\n"
            f"{result.stdout[-4000:]}{result.stderr[-2000:]}"
        )
    return pkg_dir / "build"


__all__ = [
    "CACHE_NAME",
    "CONAN_REMOTE",
    "EXTENSION",
    "RECIPE_FILE",
    "TEMP_VARIABLES",
    "TOKEN_USER",
    "WORKSPACE_FILE",
    "ConanPackageView",
    "ConanRegistry",
    "ConanResult",
    "ConanTarget",
    "build",
    "cache_name",
    "changelog_entry",
    "collected_caches",
    "conan_requirements",
    "current_version",
    "declare_requirement",
    "declared_requirements",
    "ensure_profile",
    "is_conan_package",
    "manifest_edges",
    "names_a_reference",
    "parse_toml_text",
    "profile_names_compiler",
    "profile_path",
    "publish",
    "publish_artifact",
    "publish_to_releases",
    "raise_floors",
    "recipe_identity",
    "recipe_identity_from_text",
    "restore_cache",
    "restore_collected",
    "restore_from_releases",
    "save_cache",
    "stamp_version",
    "verify_digest",
    "workspace_aside",
    "workspace_file",
]
